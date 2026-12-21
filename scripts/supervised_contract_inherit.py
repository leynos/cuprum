"""Run a supervised command with the caller's real descriptors inherited.

Both contract-verification scripts check the same thing: a supervised run that
is handed *our* stdout and stderr descriptors really writes into them, and its
descendants keep writing into them while cleanup runs. That check needs the
process's own descriptors redirected to separate files for one run, and
redirected back however the run ends — including when the run raises.

It lives here rather than in either script because the two scripts are separate
entry points that must not import each other, and because getting the redirect
wrong is invisible until a later case reads the wrong descriptor.

Only the standard library is imported, and nothing here imports ``cuprum``: the
caller supplies the run as a thunk.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ExecutionContext


@contextlib.contextmanager
def _redirect_descriptor(source: int, target: int) -> cabc.Iterator[None]:
    """Restore one descriptor even when a later acquisition or the run fails."""
    saved = os.dup(target)
    try:
        os.dup2(source, target)
        yield
    finally:
        try:
            os.dup2(saved, target)
        finally:
            os.close(saved)


def run_with_inherited_output[T](run: cabc.Callable[[], T]) -> tuple[T, str, str]:
    """Run with separate inherited files, then return both complete transcripts.

    Temporary files preserve stream identity without pipe capacity or EOF waits:
    a surviving descendant cannot prevent this probe from reporting its result.
    Nested acquisition frames restore both descriptors if setup or the run fails.

    Parameters
    ----------
    run : collections.abc.Callable[[], T]
        A zero-argument callable that performs the supervised run and returns
        its result. It must not touch the process's descriptors itself.

    Returns
    -------
    tuple[T, str, str]
        The callable's result, stdout, and stderr, decoded as UTF-8 with
        replacement.
    """
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with (
            _redirect_descriptor(stdout.fileno(), 1),
            _redirect_descriptor(stderr.fileno(), 2),
        ):
            result = run()
        stdout.seek(0)
        stderr.seek(0)
        return (
            result,
            stdout.read().decode("utf-8", "replace"),
            stderr.read().decode("utf-8", "replace"),
        )


def require_inherited_output(stdout: str, stderr: str) -> None:
    """Require the coverage markers on their own inherited streams.

    Parameters
    ----------
    stdout : str
        Transcript read from the caller's stdout descriptor.
    stderr : str
        Transcript read from the caller's stderr descriptor.

    Raises
    ------
    SystemExit
        If either marker is missing or appears on the other stream.
    """  # ruff: ignore[docstring-extraneous-exception] - require raises SystemExit.
    require(
        condition="coverage: 87.5%" in stdout and "coverage-note" not in stdout,
        message=f"inherited stdout was misrouted: {stdout!r}",
    )
    require(
        condition="coverage-note" in stderr and "coverage: 87.5%" not in stderr,
        message=f"inherited stderr was misrouted: {stderr!r}",
    )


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
    "require_inherited_output",
    "run_with_inherited_output",
    "supervised_context",
]
