"""The supervisor's process-wide signal dispositions and stream hygiene.

The supervisor is a small, stdlib-only process whose only job is to start a
command, wait for it, and clean up its subtree. Three pieces of process-wide
state have to be arranged before that loop can run and undone when it ends:
the ``SIGTERM``/``SIGINT``/``SIGHUP`` handlers that ask for cleanup, the
``SIGCHLD`` disposition and wake-up pipe that make a signal interrupt the
``select``, and the inherited copies of the command's standard descriptors.

They live here, apart from the supervision loop, because they are the one part
of the supervisor that is *global* rather than local to one run: installing
them twice, or restoring them early, is a defect the loop cannot detect. Keeping
them in one module with one installer and one restorer gives that pair a single
owner.

Failure reclaim belongs beside the signal operations because it can send a
last-resort kill to the command. It needs the command ledger to distinguish
an unreaped child from a PID that could already belong to another process.
The normal supervision loop delegates these process-wide effects here.

Only the standard library is imported: ``cuprum._supervise`` loads this module
in a fresh interpreter that has not run Cuprum's package initializer.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import os
import signal
import typing as typ

from cuprum._supervisor_cleanup import _cleanup, _Ledger
from cuprum._supervisor_fds import _LAST_STANDARD_FD, above_standard

if typ.TYPE_CHECKING:
    import subprocess

    from cuprum._supervisor_protocol import _SpawnRequest

# Bound the last-resort wait after SIGKILLing a command whose scan failed.
_COMMAND_REAP_TIMEOUT_S = 1.0


def _close_descriptors(*descriptors: int) -> tuple[OSError, ...]:
    """Attempt each close once and retain unexpected failures in order."""
    failures: list[OSError] = []
    for descriptor in descriptors:
        if descriptor < 0:
            continue
        try:
            os.close(descriptor)
        except OSError as error:
            # Closed slots are normal on entry and during partial rollback.
            # Retrying a failed close could release a reused descriptor.
            if error.errno != errno.EBADF:
                failures.append(error)
    return tuple(failures)


def close_standard_streams(protected: int) -> tuple[OSError, ...]:
    """Release inherited stream copies, preserving the control channel.

    Returns
    -------
    tuple[OSError, ...]
        Unexpected close failures. Never log to inherited stderr here because
        it belongs to the command and may itself have already closed.
    """
    streams = range(_LAST_STANDARD_FD + 1)
    return _close_descriptors(*(fd for fd in streams if fd != protected))


@dc.dataclass(frozen=True, slots=True)
class _WakeUpPipe:
    """Both ends of the wake-up pipe, so both can be released together.

    ``set_wakeup_fd`` owns a descriptor it never closes: disabling it returns
    the previous descriptor rather than releasing it. Keeping the write end
    beside the read end is what lets restoration close the pair, instead of
    leaking one descriptor per supervisor lifecycle until process exit.
    """

    read_fd: int
    write_fd: int


def _open_wake_pipe() -> _WakeUpPipe:
    """Open both ends above standard streams, rolling back partial relocation."""
    raw_read, raw_write = os.pipe()
    # A host that left one of its standard descriptors closed can make the
    # request memfd reuse that number; after it is closed the wake-up pipe
    # would otherwise reuse the same slot and be closed by
    # ``close_standard_streams``. Keep both ends above the standard streams.
    # ``above_standard`` takes ownership of its argument in every outcome, so
    # each relocation is rolled back by closing only what it did not close.
    try:
        read_fd = above_standard(raw_read)
    except BaseException:
        os.close(raw_write)
        raise
    try:
        write_fd = above_standard(raw_write)
    except BaseException:
        os.close(read_fd)
        raise
    return _WakeUpPipe(read_fd, write_fd)


def install_signal_handlers(flags: dict[str, bool]) -> _WakeUpPipe:
    """Install termination handlers and return the wake-up pipe.

    The handlers only set *flags*. ``set_wakeup_fd`` writes the signal number to
    the pipe, so a signal wakes the supervisor's ``select``. ``SIGCHLD`` is
    included so a command exit wakes the wait promptly.

    A failure partway through installation closes whatever this call already
    created or relocated, so a supervisor that cannot install its handlers
    exits without leaving either end open.

    Parameters
    ----------
    flags : dict[str, bool]
        The mutable run state whose ``terminate`` flag the handlers set.

    Returns
    -------
    _WakeUpPipe
        Both ends of the wake-up pipe.
    """
    pipe = _open_wake_pipe()
    try:
        os.set_blocking(pipe.write_fd, False)

        def _terminate(_number: int, _frame: object) -> None:
            """Record that a termination signal asked for cleanup."""
            flags["terminate"] = True

        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(number) != signal.SIG_IGN:
                signal.signal(number, _terminate)
        signal.signal(signal.SIGCHLD, lambda _number, _frame: None)
        signal.set_wakeup_fd(pipe.write_fd)
    except BaseException:
        _close_descriptors(pipe.read_fd, pipe.write_fd)
        raise
    return pipe


def restore_signal_handlers(pipe: _WakeUpPipe) -> tuple[OSError, ...]:
    """Restore dispositions and release the wake-up descriptors once.

    Returns
    -------
    tuple[OSError, ...]
        Unexpected close failures, without masking an active supervision
        exception. The dedicated supervisor exits immediately after reporting.
    """
    previous = signal.set_wakeup_fd(-1)
    for number in (
        signal.SIGTERM,
        signal.SIGINT,
        signal.SIGHUP,
        signal.SIGCHLD,
    ):
        if signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, signal.SIG_DFL)
    descriptors = (pipe.read_fd, pipe.write_fd)
    if previous >= 0 and previous not in descriptors:
        return _close_descriptors(*descriptors, previous)
    return _close_descriptors(*descriptors)


def reclaim_after_failure(
    command: subprocess.Popen[bytes] | None,
    ledger: _Ledger | None,
    request: _SpawnRequest,
) -> bool:
    """Force cleanup after supervision failed, retaining the primary failure.

    Returns
    -------
    bool
        Whether no command needs reaping or its wait has completed. Unexpected
        errors propagate to the supervision boundary after fallback cleanup.
    """
    if command is None or ledger is None:
        # Without a ledger the supervisor cannot prove it still owns the PID.
        return command is None
    try:
        _cleanup(ledger, grace=request.grace, force=True)
    finally:
        if ledger.status is None:
            # The unreaped child still owns its PID. Even a failed kill must
            # allow a bounded wait in case the command exited concurrently.
            _kill_and_wait(command)
    return True


def _kill_and_wait(command: subprocess.Popen[bytes]) -> None:
    """Reap the directly owned child even if it races the last signal."""
    try:
        command.kill()
    finally:
        command.wait(timeout=_COMMAND_REAP_TIMEOUT_S)


__all__ = [
    "_WakeUpPipe",
    "close_standard_streams",
    "install_signal_handlers",
    "reclaim_after_failure",
    "restore_signal_handlers",
]
