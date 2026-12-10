"""Supervise a guarded child where ``exec`` cannot carry the worktree lock.

On Windows the launcher cannot replace itself with the guarded command: the
lock must stay in the parent, and the command's descendants must be supervised.
This module owns that path. It creates the child suspended, assigns it to a job
object, resumes it, and drains the job on normal exit and on interruption.

Closing the job on a normal exit is what keeps the lock honest: a descendant
that outlives the foreground command either stops within the drain bound or is
force-terminated before the descriptor closes. A known build daemon preserves
the command's status; any other leftover fails the run because its work may
have been required. A child that cannot be resumed never
ran, so the launcher fails instead of reporting a command that silently did
nothing.

The module imports only the standard library. The ``scripts`` sibling import
is the same narrow bootstrap exception the launcher documents.
"""

from __future__ import annotations

import pathlib as pth
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# The module runs both as part of the launcher and as ``scripts.*`` from the
# tests. Adding the repository root makes the sibling import resolve in both
# cases without depending on the protected project environment.
_REPOSITORY_ROOT = pth.Path(__file__).resolve().parent.parent
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

# The import follows the bootstrap path insertion by design.
from scripts.environment_lock_windows import (  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap path.
    CREATE_SUSPENDED,
    TERMINATION_TIMEOUT_MS,
    WindowsJob,
    resume_process,
)


def _terminate_tree(process: subprocess.Popen[bytes]) -> None:
    """End a child and its descendants before the lock is released.

    On Windows uv can exit before the Python process it launched. Terminating
    only the direct child would close the lock descriptor while that descendant
    still uses ``.venv``, so the interruption path ends the whole tree first.
    """
    try:
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
            [  # ruff: ignore[start-process-with-partial-path] - taskkill is on PATH.
                "taskkill",
                "/PID",
                str(process.pid),
                "/T",
                "/F",
            ],
            check=False,
            capture_output=True,
        )
    except OSError as error:
        # A host without taskkill still gets the direct child terminated, but
        # a surviving descendant is not silent: the cleanup is unconfirmed.
        process.terminate()
        print(
            "[cuprum env-lock] warning: taskkill could not start "
            f"({error}); the interrupted command tree could not be "
            "confirmed stopped",
            file=sys.stderr,
            flush=True,
        )
        return
    if completed.returncode != 0:
        process.terminate()
        print(
            "[cuprum env-lock] warning: the interrupted command tree could not "
            "be confirmed stopped",
            file=sys.stderr,
            flush=True,
        )


#: Build-tool daemons that may outlive a successful guarded command. The MSVC
#: PDB server shuts down after ten idle minutes by default, and the Visual C++
#: telemetry helper likewise outlives the compiler, so no drain bound that a
#: gate can afford would see them exit.
_BUILD_DAEMONS = frozenset({"mspdbsrv.exe", "vctip.exe"})


def _only_build_daemons(descriptions: list[str]) -> bool:
    """Return whether every lingering member is a known build daemon."""
    return bool(descriptions) and all(
        description.split("(", 1)[0].lower() in _BUILD_DAEMONS
        for description in descriptions
    )


def _popen_options() -> dict[str, int]:
    """Return the platform options that keep the child under supervision.

    Windows creates the child suspended so it cannot spawn a descendant
    between ``CreateProcess`` and job assignment. The launcher resumes it only
    after the job owns it.

    Returns
    -------
    dict of str to int
        The ``Popen`` keyword arguments that suspend the child.
    """
    return {"creationflags": CREATE_SUSPENDED}


def _start_child(
    argv: cabc.Sequence[str],
    environ: cabc.Mapping[str, str],
) -> subprocess.Popen[bytes]:
    """Start the suspended child with the caller's environment."""
    # ``creationflags`` exists only on Windows; this module's caller runs only
    # there, where typeshed's Windows overload accepts it.
    popen = typ.cast("cabc.Callable[..., subprocess.Popen[bytes]]", subprocess.Popen)
    return popen(
        list(argv),
        env=dict(environ),
        creationflags=CREATE_SUSPENDED,
    )


def _abandon_suspended(
    process: subprocess.Popen[bytes],
    job: WindowsJob | None,
    *,
    reason: str,
) -> None:
    """End a suspended child that cannot run under the job.

    The command never ran, so the failure is reported and the launcher exits
    with a non-zero status rather than letting the gate look successful.
    """
    if job is None or not job.terminate():
        _terminate_tree(process)
    process.wait()
    print(
        f"[cuprum env-lock] error: {reason}; the guarded command did not run",
        file=sys.stderr,
        flush=True,
    )


def _interrupt(job: WindowsJob, process: subprocess.Popen[bytes]) -> None:
    """End the job on interruption, falling back to the tree kill."""
    if job.terminate():
        return
    print(
        "[cuprum env-lock] warning: the interrupted job did not empty; "
        "falling back to tree termination",
        file=sys.stderr,
        flush=True,
    )
    _terminate_tree(process)


def _drain_after_exit(
    job: WindowsJob,
    process: subprocess.Popen[bytes],
    status: int,
) -> int:
    """Drain the job after the foreground child exited.

    Returns
    -------
    int
        The child's status, 130 for an interrupt during the drain, or 1 when a
        lingering tree could not be terminated or had members that are not a
        known build daemon. A known build daemon left behind by a successful
        command is terminated before release without discarding the command's
        status.
    """
    try:
        drained = job.wait_empty(TERMINATION_TIMEOUT_MS)
    except KeyboardInterrupt:
        _interrupt(job, process)
        return 130
    if drained:
        return status
    lingering = job.describe_processes()
    if not job.terminate():
        print(
            "[cuprum env-lock] failure: the guarded command exited but its "
            "job still had running processes after "
            f"{TERMINATION_TIMEOUT_MS // 1000}s ({lingering}), and "
            "terminating them could not be confirmed",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if _only_build_daemons(lingering):
        print(
            "[cuprum env-lock] warning: the guarded command exited but a "
            f"build daemon was still running after "
            f"{TERMINATION_TIMEOUT_MS // 1000}s ({lingering}); it was "
            "terminated before the lock was released and the command's status "
            "is preserved",
            file=sys.stderr,
            flush=True,
        )
        return status
    print(
        "[cuprum env-lock] failure: the guarded command exited but unknown "
        f"processes were still running after {TERMINATION_TIMEOUT_MS // 1000}s "
        f"({lingering}); they were terminated before the lock was released, so "
        "the gate fails because their work may have been cut short",
        file=sys.stderr,
        flush=True,
    )
    return 1


def spawn_and_wait(
    argv: cabc.Sequence[str],
    environ: cabc.Mapping[str, str],
) -> int:
    """Run a child on platforms where the lock cannot cross ``exec``.

    Parameters
    ----------
    argv : collections.abc.Sequence of str
        The guarded command.
    environ : collections.abc.Mapping of str to str
        The environment the child inherits, including the re-entry marker.

    Returns
    -------
    int
        The child's exit status, 130 for an interrupt, or 1 when the child
        could not be supervised and therefore never ran.
    """
    with _start_child(argv, environ) as process:
        job = WindowsJob.attach(process)
        try:
            if job is None:
                _abandon_suspended(
                    process,
                    None,
                    reason="the job object could not own the suspended child",
                )
                return 1
            if not resume_process(process.pid):
                _abandon_suspended(
                    process,
                    job,
                    reason=(
                        "the guarded command could not be resumed after its "
                        "suspended start"
                    ),
                )
                return 1
            try:
                status = process.wait()
            except KeyboardInterrupt:
                _interrupt(job, process)
                process.wait()
                return 130
            return _drain_after_exit(job, process, status)
        finally:
            if job is not None:
                job.close()
